# SPDX-License-Identifier: MIT
"""End-to-end tests: the bridge against the simulated FRITZ!Box in tests/fake_aura_box.py.

The simulator listens on TCP 2066 and 49000 of 127.0.0.1 (and 127.0.0.2/.3 for the multi-device test,
which works on Linux only). Tests skip themselves if those ports can't be bound.
"""
import argparse
import asyncio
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

VIDPID = {"esp32c6": "303a:1001", "cp2102n": "10c4:ea60"}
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

    def test_cdc_acm_spinel(self):
        s = Session("esp32c6")

        async def body(s):
            await until(lambda: s.bridge.ready, 10, "session")
            return await spinel_version(s.port)

        body_, ok = self.run_session(s, body)
        self.assertTrue(ok)
        self.assertIn(b"fake-rcp", body_)
        ctrl = [(e["bm"], e["req"], e["idx"], e["out"]) for e in s.of("control") if e["bm"] == "0x21"]
        self.assertEqual(ctrl, [("0x21", "0x20", 0, "00080700000008")])  # SET_LINE_CODING only: lines untouched
        self.assertEqual([e["pipe"] for e in s.of("ep_reset")], ["0x21", "0xa1"])
        self.assertEqual(len(s.of("soap", action="DisconnectDevice")), 1)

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
