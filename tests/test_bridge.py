# SPDX-License-Identifier: MIT
"""End-to-end tests: the bridge against the simulated FRITZ!Box in tests/fake_aura_box.py.

The simulator listens on TCP 2066 and 49000 of 127.0.0.1 (and 127.0.0.2/.3 for the multi-device test,
which works on Linux only). Tests skip themselves if those ports can't be bound.
"""
import argparse
import asyncio
import base64
import json
import logging
import os
import socket
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "aura_bridge"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import aura_proto as P  # noqa: E402
import fake_aura_box as F  # noqa: E402
import run  # noqa: E402
import webui  # noqa: E402

VIDPID = {"esp32c6": "303a:1001", "nrf52840": "1915:cafe", "cp2102n": "10c4:ea60", "ft232r": "0403:6001", "ch340": "1a86:7523"}
logging.getLogger("aura-bridge").addHandler(logging.NullHandler())  # keep test output clean


def can_bind(ip):
    for port in (2066, 49000):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((ip, port))
        except OSError:
            return False
        finally:
            s.close()
    return True


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(cond, timeout, what):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)


async def zwave_transact(port, cmd):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    try:
        w.write(P.zwave_frame(cmd))
        await w.drain()
        dec, seen = P.ZwaveDecoder(), []
        while not any(k == "frame" for k, _, _ in seen):
            seen += dec.feed(await asyncio.wait_for(r.read(4096), 5))
        w.write(bytes([P.ZW_ACK]))
        await w.drain()
        return seen
    finally:
        w.close()


async def zwave_burst(port, cmds):
    """Send several requests in one write and collect the replies: long enough to span USB packets."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    try:
        w.write(b"".join(P.zwave_frame(c) for c in cmds))
        await w.drain()
        dec, seen = P.ZwaveDecoder(), []
        while sum(k == "frame" for k, _, _ in seen) < len(cmds):
            seen += dec.feed(await asyncio.wait_for(r.read(4096), 5))
        w.write(bytes([P.ZW_ACK]) * len(cmds))
        await w.drain()
        return seen
    finally:
        w.close()


async def spinel_version(port):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    try:
        w.write(P.hdlc_encode(P.spinel_get(1, P.SPINEL_PROP_NCP_VERSION)))
        await w.drain()
        dec, frames = P.HdlcDecoder(), []
        while not frames:
            frames = dec.feed(await asyncio.wait_for(r.read(4096), 5))
        return frames[0]
    finally:
        w.close()


class Session:
    """One simulated box and one bridge in this event loop."""

    def __init__(self, profile, ip="127.0.0.1", stall=None, extra=()):
        self.events = []
        self.box = F.Box(argparse.Namespace(ip=ip, profile=profile, stall_req=stall))
        self.port = free_port()
        argv = ["--name", profile, "--box", ip, "--vidpid", VIDPID[profile], "--listen", f"127.0.0.1:{self.port}",
                *extra]
        self.bridge = B.Bridge(B.build_parser().parse_args(argv), ("user", "pw"))

    def of(self, kind, **match):
        return [e for e in self.events if e.get("ev") == kind and all(e.get(k) == v for k, v in match.items())]


class BridgeEndToEnd(unittest.TestCase):
    def setUp(self):
        if not can_bind("127.0.0.1"):
            self.skipTest("cannot bind 127.0.0.1:2066/49000")
        self._ev = F.ev

    def tearDown(self):
        F.ev = self._ev

    def run_session(self, s, body):
        F.ev = lambda **kw: s.events.append(kw)

        async def main():
            await s.box.start()
            task = asyncio.create_task(s.bridge.run())
            try:
                return await body(s)
            finally:
                s.bridge.stop.set()
                await asyncio.wait_for(task, 15)
                s.box.close()
        return asyncio.run(main())

    def test_cp210x_zwave(self):
        s = Session("cp2102n", extra=["--baud", "115200", "--framing", "zwave", "--depth", "4"])

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await zwave_transact(s.port, 0x20)

        seen = self.run_session(s, body)
        frame = next(raw for k, ok, raw in seen if k == "frame" and ok)
        self.assertEqual(frame[4:8].hex(), "c0ffee42")              # home ID from MEMORY_GET_ID
        self.assertEqual([k for k, _, _ in seen][0], "ack")
        ctrl = [(e["bm"], e["req"], e["val"], e["out"]) for e in s.of("control") if e["bm"] in ("0x41", "0xc1")]
        self.assertEqual(ctrl[:6], [
            ("0x41", "0x0", "0x1", ""),                              # IFC_ENABLE
            ("0x41", "0x1e", "0x0", "00c20100"),                     # SET_BAUDRATE 115200
            ("0x41", "0x3", "0x800", ""),                            # SET_LINE_CTL 8N1
            ("0xc1", "0x14", "0x0", ""),                             # GET_FLOW
            ("0x41", "0x13", "0x0", "01000000400000008000000080000000"),  # SET_FLOW: no CTS, DTR/RTS static on
            ("0x41", "0x7", "0x303", ""),                            # SET_MHS DTR+RTS
        ])
        self.assertEqual(ctrl[-2:], [("0x41", "0x7", "0x300", ""), ("0x41", "0x0", "0x0", "")])  # clean close
        self.assertEqual([e["pipe"] for e in s.of("ep_reset")], ["0x22", "0xa2"])
        self.assertEqual(len(s.of("soap", action="DisconnectDevice")), 1)
        self.assertFalse(s.of("uart-misconfigured"))
        self.assertEqual(s.bridge.stats["frames_ok"], 1)

    def test_ftdi_zwave(self):
        s = Session("ft232r", extra=["--framing", "zwave", "--depth", "4"])

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await zwave_burst(s.port, [0x07, 0x07, 0x20])   # replies longer than one 64-byte packet

        seen = self.run_session(s, body)
        frames = [raw for k, ok, raw in seen if k == "frame"]
        self.assertEqual(len(frames), 3)
        self.assertTrue(all(ok for k, ok, _ in seen if k == "frame"))
        self.assertFalse([k for k, _, _ in seen if k not in ("frame", "ack")])     # no status bytes leaked
        self.assertEqual(frames[2][4:8].hex(), "c0ffee42")
        ctrl = [(e["req"], e["val"], e["idx"]) for e in s.of("control") if e["bm"] == "0x40"]
        self.assertEqual(ctrl[:6], [
            ("0x0", "0x0", 0),                  # RESET
            ("0x9", "0x10", 0),                 # SET_LATENCY_TIMER 16 ms
            ("0x4", "0x8", 0),                  # SET_DATA 8N1
            ("0x3", "0x1a", 0),                 # SET_BAUD_RATE 115200 (divisor 26)
            ("0x2", "0x0", 0),                  # SET_FLOW_CTRL none
            ("0x1", "0x303", 0),                # SET_MODEM_CTRL DTR+RTS
        ])
        self.assertEqual(ctrl[-2:], [("0x2", "0x0", 0), ("0x1", "0x300", 0)])     # clean close
        self.assertFalse(s.of("uart-misconfigured"))
        st = s.bridge.stats
        self.assertEqual((st["frames_ok"], st["frames_bad"], st["junk"], st["line_errors"]), (3, 0, 0, 0))
        self.assertIn("chip 0x0600", str(s.bridge.layout))
        self.assertTrue([e for e in s.of("bulk_in_split") if e["packets"] >= 2])  # status bytes mid-transfer

    def test_ch340_zwave(self):
        # The READ_REG stall marks a chip with a limited prescaler; 115200 baud doesn't need it.
        s = Session("ch340", stall=0x95, extra=["--framing", "zwave", "--depth", "4"])

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await zwave_transact(s.port, 0x20)

        seen = self.run_session(s, body)
        frame = next(raw for k, ok, raw in seen if k == "frame" and ok)
        self.assertEqual(frame[4:8].hex(), "c0ffee42")
        ctrl = [(e["bm"], e["req"], e["val"], e["idx"]) for e in s.of("control") if e["bm"] in ("0x40", "0xc0")]
        self.assertEqual(ctrl[:6], [
            ("0xc0", "0x5f", "0x0", 0),          # READ_VERSION (0x31)
            ("0x40", "0xa1", "0x0", 0),          # SERIAL_INIT
            ("0xc0", "0x95", "0x5", 0),          # READ_REG(break): stalled
            ("0x40", "0x9a", "0x1312", 0xCC83),  # prescaler 0x83, divisor 0xCC: 115200
            ("0x40", "0x9a", "0x2518", 0xC3),    # LCR 8N1
            ("0x40", "0xa4", "0xff9f", 0),       # MODEM_CTRL DTR+RTS (active low)
        ])
        self.assertEqual(ctrl[-1], ("0x40", "0xa4", "0xffff", 0))                # clean close
        self.assertFalse(s.of("uart-misconfigured"))
        self.assertEqual(s.bridge.stats["frames_ok"], 1)

    def test_cdc_acm_spinel(self):
        s = Session("esp32c6")

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await spinel_version(s.port)

        body_, ok = self.run_session(s, body)
        self.assertTrue(ok)
        self.assertIn(b"fake-rcp", body_)
        ctrl = [(e["bm"], e["req"], e["idx"], e["out"]) for e in s.of("control") if e["bm"] == "0x21"]
        # SET_LINE_CODING (115200 8N1) only: lines untouched, as a change resets an ESP32
        self.assertEqual(ctrl, [("0x21", "0x20", 0, "00c20100000008")])
        self.assertEqual([e["pipe"] for e in s.of("ep_reset")], ["0x21", "0xa1"])
        self.assertEqual(len(s.of("soap", action="DisconnectDevice")), 1)

    def test_cdc_acm_nrf52840_gets_dtr(self):
        s = Session("nrf52840")

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await spinel_version(s.port)

        body_, ok = self.run_session(s, body)
        self.assertTrue(ok)
        self.assertIn(b"nrf52840", body_)
        ctrl = [(e["req"], e["val"], e["out"]) for e in s.of("control") if e["bm"] == "0x21"]
        self.assertEqual(ctrl, [("0x20", "0x0", "00c20100000008"),    # SET_LINE_CODING 115200 8N1
                                ("0x22", "0x3", "")])                   # SET_CONTROL_LINE_STATE DTR+RTS
        self.assertFalse(s.of("cdc-port-closed"))
        self.assertEqual((s.bridge.dtr, s.bridge.rts), (True, True))

    def test_cdc_acm_nrf52840_lines_off_stays_silent(self):
        s = Session("nrf52840", extra=["--lines", "off"])

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(spinel_version(s.port), 1.5)

        self.run_session(s, body)
        self.assertTrue(s.of("cdc-port-closed"))
        self.assertEqual([e["val"] for e in s.of("control", bm="0x21", req="0x22")], ["0x0"])

    def test_setup_failure_releases_device(self):
        s = Session("cp2102n", stall=0x14, extra=["--baud", "115200", "--restart-min-interval", "600"])

        async def body(s):
            await until(lambda: s.of("soap", action="DisconnectDevice"), 10, "DisconnectDevice")

        self.run_session(s, body)
        self.assertFalse(s.bridge.ready)
        self.assertEqual(s.bridge.stats["restarts"], 0)
        self.assertEqual(s.bridge.stats["sessions"], 0)

    def test_device_missing_is_polled(self):
        s = Session("esp32c6")
        s.bridge.vid, s.bridge.pid = 0x10C4, 0xEA60                  # the box offers only the ESP32

        async def body(s):
            await until(lambda: s.bridge.waiting_for == "device", 10, "missing-device state")
            shown = s.bridge.status()["waiting"]                    # the web UI's text names what the box has
            self.assertIn("doesn't offer this device", shown)
            self.assertIn("Espressif USB JTAG/serial debug unit", shown)

        self.run_session(s, body)
        self.assertFalse(s.of("soap", action="ConnectDevice"))

    def test_crashed_app_is_started_when_device_is_back(self):
        s = Session("esp32c6", extra=["--restart-app", "core_test"])
        api = F.FakeSupervisor(B.supervisor_api.Error, "error")
        k = s.bridge.keeper
        k.api = api
        k.IDLE, k.CONFIRM, k.AFTER_START, k.POLL_IDLE = 0.3, 0.2, 0.3, 0.05

        async def body(s):
            await until(lambda: "start" in api.calls, 10, "app start")
            api.states = ["started"]
            _, w = await asyncio.open_connection("127.0.0.1", s.port)   # the started app connects
            try:
                await until(lambda: s.bridge.client is not None, 5, "client")
                n = len(api.calls)
                await asyncio.sleep(1.0)
                return len(api.calls) - n
            finally:
                w.close()

        calls_while_connected = self.run_session(s, body)
        self.assertEqual(api.calls.count("start"), 1)
        self.assertGreaterEqual(api.calls.index("start"), 3)    # probe, then two checks saw "error"
        self.assertEqual(calls_while_connected, 0)               # no polling while the app is connected
        self.assertEqual(s.bridge.stats["app_starts"], 1)
        self.assertEqual(k.starts, 0)                            # reset when the app connected


async def http(port, method, path, body=None, ctype="application/json", host=None, auth=None, head_out=None):
    """One request to the web UI; returns (status, parsed JSON or raw bytes). auth: "user:password" for
    HTTP Basic. head_out: a list that gets the response head."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    data = b"" if body is None else json.dumps(body).encode()
    head = f"{method} {path} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\nContent-Length: {len(data)}\r\n"
    if body is not None:
        head += f"Content-Type: {ctype}\r\n"
    if auth is not None:
        head += f"Authorization: Basic {base64.b64encode(auth.encode()).decode()}\r\n"
    w.write(head.encode() + b"\r\n" + data)
    await w.drain()
    raw = await asyncio.wait_for(r.read(), 10)
    w.close()
    head, _, payload = raw.partition(b"\r\n\r\n")
    if head_out is not None:
        head_out.append(head.decode())
    status = int(head.split()[1])
    return status, (json.loads(payload) if b"application/json" in head else payload)


class WebUIEndToEnd(unittest.TestCase):
    def setUp(self):
        if not can_bind("127.0.0.1"):
            self.skipTest("cannot bind 127.0.0.1:2066/49000")
        self._ev = F.ev

    def tearDown(self):
        F.ev = self._ev

    def test_add_use_and_remove_a_device(self):
        events, saved = [], []
        F.ev = lambda **kw: events.append(kw)
        app = "openthread_border_router"   # standalone (no Supervisor): services, not apps

        async def main():
            box = F.Box(argparse.Namespace(ip="127.0.0.1", profile="esp32c6", stall_req=None))
            await box.start()
            mgr = run.Manager({"devices": [], "verbose": False}, save=saved.append)
            web = webui.WebUI(mgr, "127.0.0.1", free_port(), login_check=lambda *a: (None, "No recovery here."),
                              port_check=lambda host, port: True)
            await web.start()
            try:
                st, page = await http(web.port, "GET", "/")
                self.assertEqual(st, 200)
                self.assertIn(b"Add a device", page)
                self.assertEqual((await http(web.port, "GET", "/api/state"))[1]["devices"], [])
                self.assertEqual((await http(web.port, "POST", "/api/scan", {"box": "127.0.0.1"}, "text/plain"))[0], 415)
                self.assertEqual((await http(web.port, "GET", "/nope"))[0], 404)

                st, scan = await http(web.port, "POST", "/api/scan", {"box": "127.0.0.1"})
                self.assertEqual(st, 200, scan)
                dev = scan["devices"][0]
                self.assertEqual((dev["vidpid"], dev["manufacturer"], dev["configured"]), ("303a:1001", "Espressif", None))
                self.assertEqual(dev["guess"], app)
                self.assertFalse(scan["has_login"])

                pick = {"box": "127.0.0.1", "vidpid": dev["vidpid"], "serial": dev["serial"],
                        "product": "Espressif USB JTAG/serial debug unit", "app": app}
                st, pv = await http(web.port, "POST", "/api/preview", pick)
                self.assertEqual((pv["device"]["name"], pv["device"]["listen"]), ("thread", "127.0.0.1:6638"))
                self.assertIn("socat -d tcp:127.0.0.1:6638", pv["hint"])
                self.assertEqual((await http(web.port, "POST", "/api/preview", dict(pick, app="core_zwave_js")))[0], 400)

                st, err = await http(web.port, "POST", "/api/add", pick)
                self.assertEqual(st, 400)
                self.assertIn("login", err["error"])

                port = free_port()
                st, added = await http(web.port, "POST", "/api/add",
                                       dict(pick, listen=f"127.0.0.1:{port}", username="user", password="pw"))
                self.assertEqual(st, 200, added)
                self.assertNotIn("password", added["device"])
                self.assertTrue(added["hint"].endswith("\nNo recovery here."), added["hint"])
                self.assertEqual(saved[-1]["devices"][0]["password"], "pw")
                self.assertEqual(saved[-1]["devices"][0]["service"], app)
                self.assertNotIn("restart_app", saved[-1]["devices"][0])

                bridge = mgr.running["thread"][0]
                await until(lambda: bridge.ready, 10, "session")
                for _ in range(B.DETECT_FRAMES):                  # one answer frame per query
                    _, ok = await spinel_version(port)
                    self.assertTrue(ok)
                await until(lambda: bridge.framing == "hdlc", 5, "framing detection")

                st, state = await http(web.port, "GET", "/api/state")
                self.assertNotIn('"pw"', json.dumps(state))
                self.assertEqual((state["devices"][0]["name"], state["devices"][0]["ready"]), ("thread", True))
                self.assertEqual(state["devices"][0]["app_name"], "OpenThread Border Router")
                self.assertTrue(state["standalone"])
                self.assertEqual(state["boxes"], ["127.0.0.1"])
                st, scan = await http(web.port, "POST", "/api/scan", {"box": "127.0.0.1"})
                self.assertEqual(scan["devices"][0]["configured"], "thread")

                self.assertEqual((await http(web.port, "POST", "/api/remove", {"name": "nope"}))[0], 400)
                st, _ = await http(web.port, "POST", "/api/remove", {"name": "thread"})
                self.assertEqual(st, 200)
                self.assertEqual(saved[-1]["devices"], [])
                self.assertNotIn("thread", mgr.running)
            finally:
                web.close()
                await mgr.stop_all()
                box.close()

        asyncio.run(main())
        self.assertEqual(len([e for e in events if e.get("action") == "DisconnectDevice"]), 1)

    def test_password_and_host_check(self):
        async def main():
            mgr = run.Manager({"devices": [], "verbose": False}, save=lambda o: None)
            web = webui.WebUI(mgr, "127.0.0.1", free_port(), password="sesame")
            open_ = webui.WebUI(mgr, "127.0.0.1", free_port())
            await web.start()
            await open_.start()
            try:
                head = []
                self.assertEqual((await http(web.port, "GET", "/", head_out=head))[0], 401)
                self.assertIn('WWW-Authenticate: Basic realm="FRITZ!Box USB Bridge"', head[0])
                self.assertEqual((await http(web.port, "GET", "/api/state", auth="admin:wrong"))[0], 401)
                self.assertEqual((await http(web.port, "GET", "/api/state", auth="sesame"))[0], 401)  # no colon
                st, state = await http(web.port, "GET", "/api/state", auth="anyone:sesame", host="nas:8099")
                self.assertEqual(st, 200)
                self.assertTrue(state["standalone"])
                # Without a password: only requests addressed to the loopback address.
                self.assertEqual((await http(open_.port, "GET", "/api/state"))[0], 200)
                self.assertEqual((await http(open_.port, "GET", "/api/state", host="localhost"))[0], 200)
                st, err = await http(open_.port, "GET", "/api/state", host="rebound.example:80")
                self.assertEqual(st, 403)
                self.assertIn("WEB_PASSWORD", err["error"])
            finally:
                web.close()
                open_.close()

        asyncio.run(main())

    def test_only_the_ingress_proxy_gets_an_answer(self):
        async def main():
            mgr = run.Manager({"devices": [], "verbose": False}, save=lambda o: None)
            web = webui.WebUI(mgr, "127.0.0.1", free_port(), allowed={"172.30.32.2"})
            await web.start()
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", web.port)
                writer.write(b"GET /api/state HTTP/1.1\r\nHost: x\r\n\r\n")
                await writer.drain()
                try:
                    answer = await asyncio.wait_for(reader.read(), 5)
                except ConnectionResetError:  # closed with the request unread
                    answer = b""
                self.assertEqual(answer, b"")
                writer.close()
            finally:
                web.close()

        asyncio.run(main())


class MultiDevice(unittest.TestCase):
    def setUp(self):
        if not (sys.platform.startswith("linux") and can_bind("127.0.0.2") and can_bind("127.0.0.3")):
            self.skipTest("needs 127.0.0.2 and 127.0.0.3 (Linux)")
        self._ev = F.ev

    def tearDown(self):
        F.ev = self._ev

    def test_two_boxes_one_process(self):
        a = Session("esp32c6", ip="127.0.0.2")
        b = Session("cp2102n", ip="127.0.0.3", extra=["--baud", "115200", "--framing", "zwave"])
        events = []
        F.ev = lambda **kw: events.append(kw)

        async def main():
            await a.box.start()
            await b.box.start()
            runner = asyncio.create_task(B.run_bridges([a.bridge, b.bridge]))
            try:
                await until(lambda: a.bridge.ready and b.bridge.ready, 10, "both sessions")
                frame, ok = await spinel_version(a.port)
                seen = await zwave_transact(b.port, 0x15)
                return ok, seen
            finally:
                a.bridge.stop.set()
                b.bridge.stop.set()
                await asyncio.wait_for(runner, 15)
                a.box.close()
                b.box.close()

        ok, seen = asyncio.run(main())
        self.assertTrue(ok)
        self.assertTrue(any(k == "frame" and good for k, good, _ in seen))
        self.assertEqual(len([e for e in events if e.get("action") == "DisconnectDevice"]), 2)


if __name__ == "__main__":
    unittest.main()
