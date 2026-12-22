# SPDX-License-Identifier: MIT
"""Offline unit tests: descriptor parsing, endpoint layout, Z-Wave and HDLC framing, app restarts."""
import asyncio
import contextlib
import http.server
import json
import logging
import os
import random
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "aura_bridge"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import aura_proto as P  # noqa: E402
import fake_aura_box as F  # noqa: E402
import run  # noqa: E402
import supervisor_api  # noqa: E402
import webui  # noqa: E402
import fritz_web  # noqa: E402

logging.getLogger("aura-bridge").addHandler(logging.NullHandler())  # keep test output clean


class Layout(unittest.TestCase):
    def test_esp32c6_usb_serial_jtag(self):
        # CDC control (0), CDC data (1), vendor JTAG (2): the data interface must win.
        L = B.choose_layout(0x303A, F.ESP_CFG)
        self.assertEqual((L.driver, L.ctrl_if, L.data_if, L.ep_out, L.ep_in), ("cdc-acm", 0, 1, 0x21, 0xA1))

    def test_cp2102n(self):
        L = B.choose_layout(0x10C4, F.CP_CFG)
        self.assertEqual((L.driver, L.ctrl_if, L.data_if, L.ep_out, L.ep_in), ("cp210x", 0, 0, 0x22, 0xA2))

    def test_ftdi_and_ch340(self):
        L = B.choose_layout(0x0403, F.FT_CFG)
        self.assertEqual((L.driver, L.ctrl_if, L.ep_out, L.ep_in, L.maxp_in, L.ports), ("ftdi", 0, 0x22, 0xA1, 64, 1))
        L = B.choose_layout(0x1A86, F.CH_CFG)            # the interrupt endpoint is left alone
        self.assertEqual((L.driver, L.ep_out, L.ep_in, L.maxp), ("ch34x", 0x22, 0xA2, 32))

    def test_ftdi_multi_port_requests_name_the_port(self):
        # FT2232-like: two vendor interfaces; requests for interface 0 go to port A (1).
        itf = lambda n: bytes([9, 4, n, 0, 2, 0xFF, 0xFF, 0xFF, 0]) + bytes.fromhex("07058102400000 07050202400000"
                                                                                    .replace(" ", ""))
        body = itf(0) + itf(1)
        cfg = bytes([9, 2, 9 + len(body), 0, 2, 1, 0, 0x80, 0x32]) + body
        L = B.choose_layout(0x0403, cfg)
        self.assertEqual((L.driver, L.data_if, L.ctrl_if, L.ports), ("ftdi", 0, 1, 2))

    def test_unknown_vendor_falls_back_to_raw(self):
        self.assertEqual(B.choose_layout(0x1234, F.CP_CFG).driver, "raw")

    def test_forced_driver_without_matching_interface(self):
        with self.assertRaises(ValueError):
            B.choose_layout(0x10C4, F.CP_CFG, "cdc-acm")

    def test_parse_interfaces(self):
        ifs = B.parse_interfaces(F.ESP_CFG)
        self.assertEqual([f["cls"] for f in ifs], [0x02, 0x0A, 0xFF])
        self.assertEqual(ifs[1]["eps"], [(0x01, 2, 64), (0x81, 2, 64)])

    def test_truncated_descriptor(self):
        self.assertEqual(len(B.parse_interfaces(F.ESP_CFG[:20])), 0)


class UartBridges(unittest.TestCase):
    """FTDI and CH34x line setup, against values worked out by hand from the Linux drivers' formulas."""

    def test_ftdi_line_speeds(self):
        cases = [  # baud, bcdDevice, ports, port -> SET_BAUD_RATE wValue, wIndex
            (115200, 0x0600, 1, 0, 0x001A, 0),         # FT232R: 3 MHz / 26
            (9600, 0x0600, 1, 0, 0x4138, 0),           # 312.5: an eighth code in bit 14
            (460800, 0x1000, 1, 0, 0x4006, 0),         # FT230X: 6.5
            (2_000_000, 0x0600, 1, 0, 0x0001, 0),      # 1.5 has its own code
            (3_000_000, 0x0600, 1, 0, 0x0000, 0),      # so has 1.0
            (115200, 0x0500, 2, 1, 0x001A, 0x0001),    # FT2232C: the port goes into wIndex
            (115200, 0x0900, 1, 0, 0xC068, 0x0200),    # FT232H: 120 MHz clock, 104.125, bit 17 set
            (115200, 0x0700, 2, 2, 0xC068, 0x0202),    # FT2232H, port B
            (600, 0x0900, 1, 0, 0x1388, 0x0000),       # FT232H below 1200 baud: the 48 MHz formula
        ]
        for baud, bcd, ports, port, value, index in cases:
            self.assertEqual(B.ftdi_baud(baud, bcd, ports, port), (value, index), (baud, hex(bcd)))
        for args in ((115200, 0x0200, 1, 0), (4_000_000, 0x0600, 1, 0), (13_000_000, 0x0900, 1, 0)):
            with self.assertRaises(ValueError, msg=args):
                B.ftdi_baud(*args)

    def test_ftdi_status_bytes_are_stripped(self):
        rnd = random.Random(7)
        for maxp in (64, 512):
            payload = bytes(rnd.randrange(256) for _ in range(5 * (maxp - 2) + 17))
            packets = [payload[i:i + maxp - 2] for i in range(0, len(payload), maxp - 2)]
            transfer = b"".join(b"\x31\x60" + p for p in packets)
            for cut in range(len(transfer) + 1):            # the box may split a transfer anywhere
                a, ea = B.ftdi_payload(transfer[:cut], 0, maxp)
                b, eb = B.ftdi_payload(transfer[cut:], cut, maxp)
                self.assertEqual((a + b, ea + eb), (payload, 0), (maxp, cut))
        self.assertEqual(B.ftdi_payload(b"\x31\x60", 0, 64), (b"", 0))         # status only
        damaged = b"\x31\x60" + bytes(62) + b"\x31\x68abc"                       # framing error in packet 2
        self.assertEqual(B.ftdi_payload(damaged, 0, 64), (bytes(62) + b"abc", 1))
        self.assertEqual(B.ftdi_payload(damaged[65:], 65, 64), (b"abc", 1))     # its status byte alone

    def test_ch34x_line_speeds(self):
        cases = [  # baud, limited prescaler -> divisor << 8 | fact << 2 | prescaler
            (115200, False, 0xCC03),
            (9600, False, 0xB202),
            (9677, False, 0x6506),      # an odd divisor keeps the faster clock (fact 1)...
            (9677, True, 0xB202),       # ...which limited chips can't use below prescaler 3
            (3_000_000, False, 0xFE03),
            (50, False, 0x1600),
        ]
        for baud, limited, want in cases:
            self.assertEqual(B.ch34x_divisor(baud, limited), want, (baud, limited))


class Zwave(unittest.TestCase):
    def test_frame_encoding(self):
        self.assertEqual(P.zwave_frame(0x15), bytes.fromhex("01030015e9"))
        self.assertEqual(P.zwave_frame(0x20), bytes.fromhex("01030020dc"))

    def test_decoder_any_chunking(self):
        resp = P.zwave_frame(0x15, b"Z-Wave 7.18\x00\x07", P.ZW_RESPONSE)
        bad = bytearray(P.zwave_frame(0x20, bytes.fromhex("c0ffee4201"), P.ZW_RESPONSE))
        bad[5] ^= 0x40
        req = P.zwave_frame(0x04, b"\x00\x05\x03\x20\x03\xff")
        stream = b"\x06" + resp + bytes(bad) + b"\x18" + b"\x42" + req
        want = [("ack", True), ("frame", True), ("frame", False), ("can", True), ("junk", False), ("frame", True)]
        for step in (1, 2, 3, 5, 7, len(stream)):
            d, got = P.ZwaveDecoder(), []
            for i in range(0, len(stream), step):
                got += d.feed(stream[i:i + step])
            self.assertEqual([(k, ok) for k, ok, _ in got], want, f"chunk size {step}")
            self.assertFalse(d.buf)

    def test_runaway_frame_is_dropped(self):
        d = P.ZwaveDecoder()
        d.feed(b"\x01\xff" + bytes(1100))
        self.assertLessEqual(len(d.buf), P.ZwaveDecoder.MAX_BUF)


class Hdlc(unittest.TestCase):
    def test_roundtrip_with_escapes(self):
        payload = bytes([0x81, 0x02, 0x7E, 0x7D, 0x11, 0x13, 0xF8, 0x00])
        frames = P.HdlcDecoder().feed(P.hdlc_encode(payload))
        self.assertEqual(frames, [(payload, True)])

    def test_bad_fcs(self):
        raw = bytearray(P.hdlc_encode(b"\x81\x02\x02"))
        raw[2] ^= 0x01
        self.assertEqual(P.HdlcDecoder().feed(bytes(raw))[0][1], False)


class AutoSettings(unittest.TestCase):
    """framing auto and the per-driver baud default."""

    def setUp(self):
        self._ip = B.local_ip_towards
        B.local_ip_towards = lambda host: "127.0.0.1"      # no network in unit tests

    def tearDown(self):
        B.local_ip_towards = self._ip

    def bridge(self, *extra):
        return B.Bridge(B.build_parser().parse_args(["--box", "127.0.0.1", *extra]), ("user", "pw"))

    def test_spinel_is_detected_despite_log_text(self):
        b = self.bridge()
        frames = b"".join(P.hdlc_encode(P.spinel_get(i + 1, P.SPINEL_PROP_NCP_VERSION)) for i in range(4))
        b.check_stream(b"ESP-ROM:esp32c6-20220919\r\nload:0x40800000\r\n" + frames)
        self.assertEqual(b.framing, "hdlc")
        b.check_stream(P.hdlc_encode(b"\x81\x02\x02"))      # counted once detected
        self.assertEqual(b.stats["frames_ok"], 1)

    def test_zwave_is_detected(self):
        b = self.bridge()
        for _ in range(3):
            b.check_stream(b"\x06" + P.zwave_frame(0x15, b"Z-Wave 7.17\x00\x07", P.ZW_RESPONSE))
        self.assertEqual(b.framing, "zwave")

    def test_unknown_format_turns_the_check_off(self):
        for seed in range(5):
            b = self.bridge()
            rnd = random.Random(seed)
            for _ in range(B.DETECT_BYTES // 4096 + 1):
                b.check_stream(bytes(rnd.getrandbits(8) for _ in range(4096)))
            self.assertEqual(b.framing, "none", f"seed {seed}")

    def test_configured_framing_is_kept(self):
        self.assertEqual(self.bridge("--framing", "zwave").framing, "zwave")

    def test_zigbee_protocols_are_detected(self):
        streams = {
            # The NCP's RSTACK, then a data frame and an ACK.
            "ezsp": P.ash_frame(b"\xc1\x02\x02") + P.ash_frame(b"\x01\x42\x21\xa8\x7e\x11") + P.ash_frame(b"\x81"),
            # SYS_RESET_IND, then the answer to SYS_PING, then a ZDO state change.
            "znp": P.znp_frame(0x41, 0x80, bytes.fromhex("0002020107")) + P.znp_frame(0x61, 0x01, b"\x59\x06")
                   + P.znp_frame(0x45, 0xC0, b"\x09"),
            # Device state and version answers.
            "deconz": P.deconz_frame(bytes.fromhex("0701000800a6c0db")) + P.deconz_frame(bytes.fromhex("0d0200090000"))
                      + P.deconz_frame(bytes.fromhex("0703000800aa0000")),
        }
        for kind, stream in streams.items():
            b = self.bridge()
            b.check_stream(stream)
            self.assertEqual(b.framing, kind)

    def test_baud_default(self):
        b = self.bridge()
        for vid, cfg in ((0x303A, F.ESP_CFG), (0x10C4, F.CP_CFG)):
            b.layout = B.choose_layout(vid, cfg)
            self.assertEqual(b.baud, 115200)
        self.assertEqual(self.bridge("--baud", "9600").baud, 9600)


class Zigbee(unittest.TestCase):
    """The Zigbee decoders against frames from the specifications, and against damage."""

    def chunked(self, decoder, stream):
        for step in (1, 2, 3, 7, len(stream)):
            d, got = decoder(), []
            for i in range(0, len(stream), step):
                got += d.feed(stream[i:i + step])
            yield step, [(k, ok) for k, ok, _ in got if k == "frame"]

    def test_ash_frames_from_ug101(self):
        self.assertEqual(P.ash_frame(b"\xc0"), bytes.fromhex("c038bc7e"))             # RST
        self.assertEqual(P.ash_frame(b"\xc1\x02\x02"), bytes.fromhex("c102029b7b7e"))  # RSTACK
        # As a host sends RST: Cancel first, which drops whatever came before.
        self.assertEqual(P.AshDecoder().feed(bytes.fromhex("4242") + bytes.fromhex("1ac038bc7e")),
                         [("frame", True, bytes.fromhex("c038bc"))])

    def test_ash_escapes_flow_control_and_damage(self):
        body = bytes([0x01, 0x7E, 0x7D, 0x11, 0x13, 0x18, 0x1A, 0x42])          # every reserved byte
        good = P.ash_frame(body)
        bad = bytearray(P.ash_frame(b"\x02\x10\x20"))
        bad[1] ^= 0x04
        sub = P.ash_frame(b"\x03\x30")[:1] + b"\x18" + P.ash_frame(b"\x03\x30")[1:]
        stream = good[:3] + b"\x11" + good[3:] + bytes(bad) + sub + P.ash_frame(b"\x81") + b"\x7e"
        for step, got in self.chunked(P.AshDecoder, stream):
            self.assertEqual(got, [("frame", True), ("frame", False), ("frame", False), ("frame", True)], step)
        self.assertEqual(P.AshDecoder().feed(good)[0][2][:-2], body)

    def test_znp_frames(self):
        self.assertEqual(P.znp_frame(0x21, 0x01), bytes.fromhex("fe00210120"))      # SYS_PING request
        bad = bytearray(P.znp_frame(0x61, 0x01, b"\x59\x06"))
        bad[-1] ^= 0xFF
        stream = b"\x00junk" + P.znp_frame(0x61, 0x01, b"\x59\x06") + bytes(bad) + P.znp_frame(0x45, 0xC0, b"\x09")
        for step, got in self.chunked(P.ZnpDecoder, stream):
            self.assertEqual(got, [("frame", True), ("frame", False), ("frame", True)], step)

    def test_deconz_frames(self):
        # Checksum as zigpy-deconz computes it: the two's complement of the byte sum, little-endian.
        self.assertEqual(P.deconz_frame(bytes.fromhex("0d01000500")), bytes.fromhex("c00d01000500edffc0"))
        body = bytes.fromhex("0701000800c0db00")                                  # END and ESC inside
        bad = bytearray(P.deconz_frame(bytes.fromhex("0d0200090000")))
        bad[2] ^= 0x01
        stream = P.deconz_frame(body) + bytes(bad) + b"\xc0\xdb\x42\xc0" + P.deconz_frame(bytes.fromhex("0d01000500"))
        for step, got in self.chunked(P.DeconzDecoder, stream):
            self.assertEqual(got, [("frame", True), ("frame", False), ("frame", False), ("frame", True)], step)
        self.assertEqual(P.DeconzDecoder().feed(P.deconz_frame(body))[0][2][:-2], body)

    def test_other_formats_are_not_taken_for_zigbee(self):
        spinel = b"".join(P.hdlc_encode(P.spinel_get(i + 1, P.SPINEL_PROP_NCP_VERSION)) for i in range(8))
        zwave = b"".join(b"\x06" + P.zwave_frame(0x15, b"Z-Wave 7.17\x00\x07", P.ZW_RESPONSE) for _ in range(8))
        for name, stream in (("spinel", spinel), ("zwave", zwave)):
            for cls in (P.AshDecoder, P.ZnpDecoder, P.DeconzDecoder):
                self.assertFalse([1 for k, ok, _ in cls().feed(stream) if k == "frame" and ok], f"{name} {cls.__name__}")


class Keeper(unittest.TestCase):
    """AppKeeper.check() runs only while the device is connected and no client is there."""

    def keeper(self, *states):
        api = F.FakeSupervisor(supervisor_api.Error, *states)
        return B.AppKeeper("core_test", logging.getLogger("aura-bridge.test"), api), api

    def checks(self, k, n):
        async def go():
            return [await k.check() for _ in range(n)]
        return asyncio.run(go())

    def test_crashed_app_is_started_after_a_second_look(self):
        k, api = self.keeper("error")
        self.assertEqual(self.checks(k, 2), [k.CONFIRM, k.AFTER_START])
        self.assertEqual(api.calls, ["state", "state", "start"])

    def test_watchdog_restart_in_progress_goes_first(self):
        k, api = self.keeper("error", "startup")
        self.assertEqual(self.checks(k, 2), [k.CONFIRM, k.POLL_RUNNING])
        self.assertNotIn("start", api.calls)

    def test_app_stopped_on_purpose_is_left_alone(self):
        k, api = self.keeper("stopped")
        self.assertEqual(self.checks(k, 3), [k.POLL_STOPPED] * 3)
        self.assertNotIn("start", api.calls)

    def test_gives_up_until_the_app_connects(self):
        k, api = self.keeper("error")
        self.checks(k, 2 * k.MAX_STARTS + 4)
        self.assertEqual(api.calls.count("start"), k.MAX_STARTS)
        self.assertTrue(k.gave_up)
        k.connected()
        self.checks(k, 2)
        self.assertEqual(api.calls.count("start"), k.MAX_STARTS + 1)

    def test_api_error_is_retried(self):
        k, api = self.keeper(supervisor_api.Error("URLError: timed out"), "error")
        self.assertEqual(self.checks(k, 3), [k.POLL_API_ERROR, k.CONFIRM, k.AFTER_START])

    def test_probe(self):
        E = supervisor_api.Error
        cases = (("started", True), (E("HTTP 400: App is not installed", 400), False),
                 (E("no SUPERVISOR_TOKEN", 0), False), (E("URLError: timed out"), None), (E("HTTP 502", 502), None))
        for state, want in cases:
            k, _ = self.keeper(state)
            self.assertEqual(asyncio.run(k.probe()), want, state)

    def test_no_supervisor_outside_home_assistant(self):
        with env(SUPERVISOR_SOCKET=None, SUPERVISOR_TOKEN=None):
            with self.assertRaises(supervisor_api.Error) as cm:
                supervisor_api.app_state("core_test")
        self.assertEqual(cm.exception.status, 0)


@contextlib.contextmanager
def env(**values):
    """Set (or, for None, remove) environment variables for the duration of a block."""
    def put(items):
        for k, v in items:
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    old = [(k, os.environ.get(k)) for k in values]
    try:
        put(values.items())
        yield
    finally:
        put(old)


class SupervisorSocket(unittest.TestCase):
    """supervisor_api against a fake Supervisor on a Unix socket, the way an app reaches it."""

    def setUp(self):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                seen.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path == "/addons/core_test/info":
                    self.answer(200, {"result": "ok", "data": {"state": "error"}})
                else:
                    self.answer(404, {"result": "error", "message": "App nope does not exist"})

            def do_POST(self):
                seen.append(("POST", self.path, self.headers.get("Authorization")))
                self.answer(200, {"result": "ok", "data": {}})

            def address_string(self):
                return "app"

            def log_message(self, *args):
                pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.dir = tempfile.mkdtemp(prefix="sv")
        self.path = os.path.join(self.dir, "supervisor.sock")
        try:
            self.server = Server(self.path, Handler)
        except OSError as e:
            os.rmdir(self.dir)
            self.skipTest(f"cannot bind a Unix socket: {e}")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        os.unlink(self.path)
        os.rmdir(self.dir)

    def test_socket_is_used_without_a_token(self):
        with env(SUPERVISOR_SOCKET=self.path, SUPERVISOR_TOKEN="secret"):
            self.assertEqual(supervisor_api.app_state("core_test"), "error")
            supervisor_api.start_app("core_test")
            with self.assertRaises(supervisor_api.Error) as cm:
                supervisor_api.app_state("nope")
        self.assertEqual(cm.exception.status, 404)
        self.assertIn("does not exist", str(cm.exception))
        self.assertEqual(self.seen, [("GET", "/addons/core_test/info", None),
                                     ("POST", "/addons/core_test/start", None),
                                     ("GET", "/addons/nope/info", None)])


class AppOptions(unittest.TestCase):
    def test_device_options_to_arguments(self):
        d = {"name": "thread", "box": "192.168.178.1", "listen": "127.0.0.1:6638", "vidpid": "303a:1001",
             "serial": "", "restart_app": "core_openthread_border_router"}
        a = B.build_parser().parse_args(run.device_argv(d))
        self.assertEqual((a.restart_app, a.serial, a.listen), ("core_openthread_border_router", "", "127.0.0.1:6638"))
        self.assertTrue(run.SLUG.match("core_zwave_js") and run.SLUG.match("a0d7b954_vscode"))
        self.assertFalse(run.SLUG.match("core zwave") or run.SLUG.match("../x"))


class StartUp(unittest.TestCase):
    """How run.py decides where and how to serve the web UI, and where its options come from."""

    def test_web_address(self):
        ok = lambda addr, password=None, supervised=False: run.web_problem(addr, password, supervised) is None
        self.assertTrue(ok("127.0.0.1:8099"))
        self.assertTrue(ok("localhost:8099"))
        self.assertTrue(ok("[::1]:8099"))
        self.assertTrue(ok("0.0.0.0:8099", password="pw"))
        self.assertTrue(ok("0.0.0.0:8099", supervised=True))    # the ingress port is guarded by Home Assistant
        self.assertFalse(ok("0.0.0.0:8099"))
        self.assertFalse(ok("192.168.178.5:8099"))
        self.assertIn("WEB_PASSWORD", run.web_problem("0.0.0.0:8099", None, False))
        for bad in ("8099", "0.0.0.0", "0.0.0.0:http", "0.0.0.0:0", "0.0.0.0:70000", ":8099"):
            self.assertFalse(ok(bad, password="pw"), bad)

    def test_supervised(self):
        with env(SUPERVISOR_SOCKET=None, SUPERVISOR_TOKEN=None):
            self.assertFalse(run.is_supervised())
        with env(SUPERVISOR_SOCKET=None, SUPERVISOR_TOKEN="t"):
            self.assertTrue(run.is_supervised())

    def test_options_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "options.json")
            with self.assertRaises(FileNotFoundError):
                run.load_options(path, create=False)
            self.assertEqual(run.load_options(path, create=True), {"devices": [], "verbose": False})
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)    # it will hold FRITZ!Box logins
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"devices": [{"name": "thread"}], "verbose": True}, f)
            self.assertEqual(run.load_options(path, create=True)["devices"], [{"name": "thread"}])


class WebDefaults(unittest.TestCase):
    """What the web UI fills in when the user only picks a box, a device and an app."""

    def ui(self, devices=(), busy=()):
        mgr = type("Mgr", (), {"devices": list(devices)})()
        return webui.WebUI(mgr, "172.30.32.1", 8099, api=object(), own_slug="local_aura_bridge",
                           port_check=lambda host, port: port not in busy)

    def test_presets(self):
        ui = self.ui()
        t = ui.build({"box": "192.168.178.1", "vidpid": "303A:1001", "serial": "S1",
                      "app": "core_openthread_border_router"})
        self.assertEqual(t, {"name": "thread", "box": "192.168.178.1", "vidpid": "303a:1001",
                             "listen": "127.0.0.1:6638", "serial": "S1",
                             "restart_app": "core_openthread_border_router", "baud": 460800})
        z = ui.build({"box": "192.168.178.1", "vidpid": "10c4:ea60", "app": "core_zwave_js"})
        self.assertEqual((z["name"], z["listen"], z["baud"]), ("zwave", "172.30.32.1:6638", 115200))
        self.assertIn("tcp://172.30.32.1:6638", webui.hint_for(z))

    def test_names_and_ports_do_not_clash(self):
        ui = self.ui(devices=[{"name": "thread", "listen": "127.0.0.1:6638"}], busy={6639})
        t = ui.build({"box": "fritz.box", "vidpid": "303a:1001", "app": "core_openthread_border_router"})
        self.assertEqual((t["name"], t["listen"]), ("thread-2", "127.0.0.1:6640"))

    def test_hints(self):
        # The address on a line of its own (a block with a Copy button); option names as the app shows them.
        t = {"name": "thread", "listen": "127.0.0.1:6638", "restart_app": "core_openthread_border_router"}
        self.assertIn("as Network Device:\n`127.0.0.1:6638`\n", webui.hint_for(t))
        z = {"name": "zwave", "listen": "172.30.32.1:6639", "restart_app": "core_zwave_js"}
        self.assertTrue(webui.hint_for(z).endswith("as Socket:\n`tcp://172.30.32.1:6639`"))
        # A second device for an app that takes one: the card says which one the app uses.
        t2 = dict(t, name="thread-2", listen="127.0.0.1:6640")
        ui = self.ui(devices=[t, z, t2])
        self.assertTrue(ui.hint(t2).endswith(
            "\nOpenThread Border Router uses one device at a time, and thread (127.0.0.1:6638) is set up for it "
            "too. The app uses the one whose address you enter."))
        self.assertIn("thread-2 (127.0.0.1:6640) is set up", ui.hint(t))
        self.assertEqual(ui.hint(z), webui.hint_for(z))
        t3 = dict(t, name="thread-3", listen="127.0.0.1:6641")
        self.assertIn("thread (127.0.0.1:6638) and thread-2 (127.0.0.1:6640) are set up",
                      self.ui(devices=[t, t2, t3]).hint(t3))

    def test_other_program(self):
        d = self.ui().build({"box": "fritz.box", "vidpid": "1a86:7523", "product": "QinHeng USB Serial"})
        self.assertEqual((d["name"], d["listen"]), ("qinheng-usb-serial", "172.30.32.1:6638"))
        self.assertNotIn("restart_app", d)
        self.assertNotIn("baud", d)  # the bridge's default
        self.assertEqual(webui.hint_for(d, "address"), "socket://172.30.32.1:6638")
        self.assertIn("ZHA", webui.hint_for(d))

    def test_zigbee(self):
        ui = self.ui()
        for app in ("45df7312_zigbee2mqtt", "45df7312_zigbee2mqtt_edge"):
            d = ui.build({"box": "fritz.box", "vidpid": "10c4:ea60", "app": app})
            self.assertEqual(d, {"name": "zigbee", "box": "fritz.box", "vidpid": "10c4:ea60",
                                 "listen": "172.30.32.1:6638", "restart_app": app})
            self.assertEqual(webui.hint_for(d, "address"), "tcp://172.30.32.1:6638")
            self.assertIn("adapter", webui.hint_for(d))
        # ZHA has no app: the generic setup, named after the radio.
        d = ui.build({"box": "fritz.box", "vidpid": "1cf1:0030", "product": "ConBee II"})
        self.assertEqual((d["name"], d["listen"]), ("zigbee", "172.30.32.1:6638"))

    def test_app_guess(self):
        z2m, zwave, otbr = "45df7312_zigbee2mqtt", "core_zwave_js", "core_openthread_border_router"
        every = {z2m, zwave, otbr}
        dev = lambda vidpid, manufacturer, name: {"vidpid": vidpid, "manufacturer": manufacturer, "name": name}
        cases = [
            (dev("10c4:ea60", "Nabu Casa", "SkyConnect v1.0"), every, z2m),
            (dev("10c4:ea60", "Nabu Casa", "Home Assistant Connect ZBT-1"), {zwave}, ""),     # ZHA
            (dev("10c4:ea60", "ITead", "Sonoff Zigbee 3.0 USB Dongle Plus"), {z2m + "_edge"}, z2m + "_edge"),
            (dev("1cf1:0030", "dresden elektronik ingenieurtechnik GmbH", "ConBee II"), every, z2m),
            (dev("1a86:55d4", "SMLIGHT", "SLZB-07"), set(), ""),
            (dev("10c4:ea60", "Silicon Labs", "CP2102N USB to UART Bridge Controller"), every, zwave),
            (dev("10c4:ea60", "Silicon Labs", "CP2102N USB to UART Bridge Controller"), {otbr}, None),
            (dev("0658:0200", None, "Zooz ZST10 700 Z-Wave Stick"), every, zwave),
            (dev("303a:1001", "Espressif", "USB JTAG/serial debug unit"), every, otbr),
            (dev("1a86:7523", None, "USB Serial"), every, None),
        ]
        for d, installed, want in cases:
            self.assertEqual(webui.guess_app(d, installed), want, d)

    def test_refused(self):
        ui = self.ui()
        for body in ({"box": "fritz.box", "vidpid": "303a"},
                     {"box": "fritz.box; rm", "vidpid": "303a:1001"},
                     {"box": "fritz.box", "vidpid": "303a:1001", "app": "local_aura_bridge"},
                     {"box": "fritz.box", "vidpid": "303a:1001", "driver": "usb-storage"},
                     {"box": "fritz.box", "vidpid": "303a:1001", "baud": "fast"}):
            with self.assertRaises(webui.HttpError, msg=body):
                ui.build(body)

    def test_saved_fields_follow_the_schema(self):
        # The web UI saves entries in schema order; a field missing from FIELDS would be dropped.
        import re
        cfg = os.path.join(os.path.dirname(os.path.abspath(webui.__file__)), "config.yaml")
        with open(cfg, encoding="utf-8") as f:
            schema = f.read().split("\nschema:\n", 1)[1]
        block = schema.split("\n  devices:\n", 1)[1].split("\n  verbose:")[0]
        keys = tuple(re.findall(r"^\s+(?:- )?([a-z_]+):", block, re.M))
        self.assertEqual(webui.FIELDS, keys)

    def test_standalone(self):
        # Without the Supervisor: services instead of apps, saved as "service", served on listen_host.
        mgr = type("Mgr", (), {"devices": []})()
        ui = webui.WebUI(mgr, "0.0.0.0", 8099, port_check=lambda host, port: True)
        t = ui.build({"box": "fritz.box", "vidpid": "303a:1001", "app": "openthread_border_router"})
        self.assertEqual(t, {"name": "thread", "box": "fritz.box", "vidpid": "303a:1001",
                             "listen": "127.0.0.1:6638", "service": "openthread_border_router", "baud": 460800})
        self.assertEqual(webui.hint_for(t, "address"), "127.0.0.1:6638")
        self.assertIn("socat -d tcp:127.0.0.1:6638,forever", webui.hint_for(t))
        ui = webui.WebUI(mgr, "0.0.0.0", 8099, port_check=lambda host, port: True, listen_host="192.168.178.5")
        z = ui.build({"box": "fritz.box", "vidpid": "10c4:ea60", "app": "zwave_js"})
        self.assertEqual((z["name"], z["listen"], z["baud"]), ("zwave", "192.168.178.5:6638", 115200))
        self.assertEqual(webui.hint_for(z, "address"), "tcp://192.168.178.5:6638")
        g = ui.build({"box": "fritz.box", "vidpid": "1cf1:0030", "product": "ConBee II"})
        self.assertNotIn("service", g)
        self.assertEqual(webui.hint_for(g, "address"), "socket://192.168.178.5:6638")
        for app in ("core_zwave_js", "../x"):
            with self.assertRaises(webui.HttpError):
                ui.build({"box": "fritz.box", "vidpid": "10c4:ea60", "app": app})
        services = set(webui.SERVICES)
        self.assertEqual(webui.guess_app({"vidpid": "303a:1001", "manufacturer": "Espressif", "name": ""}, services),
                         "openthread_border_router")
        self.assertEqual(webui.guess_app({"vidpid": "1cf1:0030", "manufacturer": "", "name": "ConBee II"}, services),
                         "zigbee2mqtt")
        self.assertEqual(webui.guess_app({"vidpid": "0658:0200", "manufacturer": "", "name": "Z-Wave"}, services),
                         "zwave_js")
        self.assertIsNone(run.check_device(dict(t, username="u", password="p"), []))

    def test_password(self):
        import base64
        ui = webui.WebUI(None, "0.0.0.0", 8099, password="se:same")
        basic = lambda s: {"authorization": "Basic " + base64.b64encode(s.encode()).decode()}
        self.assertTrue(ui.authorized(basic("admin:se:same")))
        self.assertTrue(ui.authorized(basic(":se:same")))
        self.assertTrue(ui.authorized({"authorization": "basic " + basic("x:se:same")["authorization"][6:]}))
        for h in ({}, basic("admin:wrong"), basic("se:same"), {"authorization": "Bearer se:same"},
                  {"authorization": "Basic !!!"}):
            self.assertFalse(ui.authorized(h), h)
        self.assertTrue(webui.WebUI(None, "127.0.0.1", 8099).authorized({}))
        for host in ("127.0.0.1:8099", "localhost", "LOCALHOST:1", "[::1]:8099", "127.1.2.3"):
            self.assertTrue(webui.local_name(host), host)
        for host in ("", "nas:8099", "127.0.0.1.example", "192.168.178.5:8099", "[fe80::1]:8099"):
            self.assertFalse(webui.local_name(host), host)

    def test_readable_errors(self):
        import socket
        import urllib.error
        self.assertEqual(webui.why(urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))),
                         "Connection refused")
        self.assertEqual(webui.why(urllib.error.URLError(socket.timeout("timed out"))), "timed out")
        with urllib.error.HTTPError("u", 404, "Not Found", {}, None) as e:
            self.assertEqual(webui.why(e), "HTTP 404 Not Found")
        self.assertEqual(webui.why(RuntimeError("login failed (block time 4 s)")), "login failed (block time 4 s)")


class MissingWebApi(unittest.TestCase):
    """FRITZ!OS 7.30 has no /api/v0/generic/aura: it answers HTTP 200 with the 404 in the body."""
    BODY = {"errors": [{"message": "Internal Server Error (ERR_NOT_FOUND)",
                        "extensions": {"httpStatusCode": 404, "code": "Not Found"}}]}

    def setUp(self):
        self.seen, self.body = [], self.BODY
        case = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                case.seen.append((self.command, self.path.split("?")[0]))
                data = json.dumps(case.body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_PUT = answer

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.box = f"127.0.0.1:{srv.server_port}"

        def login(web):
            web.sid = "1" * 16
        for p in (mock.patch.object(fritz_web.FritzWeb, "login", login),
                  mock.patch.object(webui.Aura, "call", side_effect=RuntimeError("ConnectDevice: HTTP 500 714"))):
            p.start()
            self.addCleanup(p.stop)

    def test_error_in_the_body_is_raised(self):
        with self.assertRaises(fritz_web.ApiError) as cm:
            fritz_web.FritzWeb(self.box, "u", "p").get_aura()
        self.assertTrue(fritz_web.api_missing(cm.exception))
        self.assertEqual(webui.why(cm.exception), "HTTP 404 Not Found")

    def test_restart_stops_before_switching(self):
        with self.assertRaises(fritz_web.ApiError):
            fritz_web.restart_aura(self.box, "u", "p", log=lambda *a: None)
        self.assertNotIn("PUT", [m for m, _ in self.seen])

    def test_login_check(self):
        self.assertEqual(webui.check_login(self.box, "u", "p"), (None, webui.NO_RECOVERY))
        self.body = {"enabled": "1"}
        self.assertEqual(webui.check_login(self.box, "u", "p"), (None, ""))
        self.body = {"errors": [{"message": "no", "extensions": {"httpStatusCode": 403, "code": "Forbidden"}}]}
        err, note = webui.check_login(self.box, "u", "p")
        self.assertIn("HTTP 403 Forbidden", err)
        self.assertEqual(note, "")

    def test_bridge_tells_the_user(self):
        bridge = B.Bridge(B.build_parser().parse_args(["--box", "127.0.0.1"]), ("user", "pw"))
        bridge.a.box = self.box
        with self.assertLogs(bridge.log, "ERROR") as logs:
            asyncio.run(bridge.restart_aura("test"))
        self.assertIn("no automatic recovery", logs.output[0])
        self.assertIn("by hand", bridge.waiting_msg)


class FakeManager:
    def __init__(self, devices=()):
        self.devices = [dict(d) for d in devices]

    async def add(self, d):
        self.devices.append(d)

    async def remove(self, name):
        self.devices = [d for d in self.devices if d["name"] != name]

    def login_for(self, box):
        return ("u", "p")

    def status(self):
        return [dict(d) for d in self.devices]


class FakeApps:
    """The Supervisor API as the web UI uses it for the extra app: its options and state."""
    Error = supervisor_api.Error

    def __init__(self, radios=(), state="started", fail_save=False):
        self.options = {"radios": [dict(r) for r in radios], "firewall": True, "otbr_log_level": "notice"}
        self.state, self.fail_save, self.calls = state, fail_save, []

    def installed_apps(self):
        return [{"slug": s, "name": s, "state": "started"}
                for s in ("core_openthread_border_router", "385788ac_extra_otbr", "core_zwave_js")]

    def app_info(self, slug):
        self.calls.append("info")
        return {"state": self.state, "options": json.loads(json.dumps(self.options))}

    def set_app_options(self, slug, options):
        self.calls.append("save")
        if self.fail_save:
            raise self.Error("HTTP 400: does not match the schema", 400)
        self.options = options

    def app_state(self, slug):
        self.calls.append("state")
        return self.state

    def restart_app(self, slug):
        self.calls.append("restart")

    def start_app(self, slug):
        self.calls.append("start")


class ExtraApp(unittest.TestCase):
    """The Extra Thread Border Routers app: the bridge keeps its list of radios."""
    SLUG = "385788ac_extra_otbr"
    OTBR = {"name": "thread", "box": "fritz.box", "vidpid": "303a:1001", "listen": "127.0.0.1:6638",
            "restart_app": "core_openthread_border_router", "baud": 460800}

    def ui(self, api, devices=()):
        return webui.WebUI(FakeManager(devices), "172.30.32.1", 8099, api=api, own_slug="385788ac_aura_bridge",
                           port_check=lambda host, port: True)

    @staticmethod
    def run_ui(ui, coro):
        async def go():
            r = await coro
            while ui.tasks:                     # the restart runs in the background
                await asyncio.gather(*ui.tasks)
            return r
        return asyncio.run(go())

    def add(self, ui, **kw):
        return self.run_ui(ui, ui.api_add(dict({"box": "fritz.box", "vidpid": "303a:1001", "app": self.SLUG}, **kw)))

    def test_guess(self):
        otbr, extra = "core_openthread_border_router", self.SLUG
        esp = {"vidpid": "303a:1001", "manufacturer": "Espressif", "name": "USB JTAG/serial debug unit"}
        nordic = {"vidpid": "1915:cafe", "manufacturer": "Nordic Semiconductor", "name": "nRF528xx OpenThread"}
        for d in (esp, nordic):
            self.assertEqual(webui.guess_app(d, {otbr, extra}), otbr)
            self.assertEqual(webui.guess_app(d, {otbr, extra}, used={otbr}), extra)    # the second radio
            self.assertEqual(webui.guess_app(d, {otbr}, used={otbr}), otbr)
            self.assertEqual(webui.guess_app(d, {extra}), extra)

    def test_preset(self):
        ui = self.ui(FakeApps(), devices=[self.OTBR])
        d = ui.build({"box": "fritz.box", "vidpid": "303a:1001", "app": self.SLUG})
        self.assertEqual((d["name"], d["listen"], d["baud"], d["restart_app"]),
                         ("thread-2", "127.0.0.1:6639", 460800, self.SLUG))
        self.assertTrue(ui.hint(d).startswith("Nothing to enter."))
        two = self.ui(FakeApps(), devices=[dict(d), dict(d, name="thread-3", listen="127.0.0.1:6640")])
        self.assertNotIn("one device at a time", two.hint(d))       # it takes any number
        self.assertEqual(webui.radio_for(dict(d, listen="0.0.0.0:6639")),
                         {"name": "thread-2", "network_device": "127.0.0.1:6639"})
        with mock.patch.object(webui.time, "monotonic", return_value=5.0):   # just after a boot
            state = asyncio.run(ui.api_state())
        self.assertIn(self.SLUG, state["presets"])
        self.assertEqual(state["apps"][-1]["slug"], "core_zwave_js")    # the known apps first, extra included
        self.assertEqual(webui.app_preset("local_extra_otbr"), webui.EXTRA_OTBR)

    def test_add(self):
        api = FakeApps(radios=[{"name": "other", "network_device": "192.168.1.5:6638"}])
        ui = self.ui(api, devices=[self.OTBR])
        r = self.add(ui)
        self.assertEqual(r["device"]["name"], "thread-2")
        self.assertEqual(api.options["radios"], [{"name": "other", "network_device": "192.168.1.5:6638"},
                                                 {"name": "thread-2", "network_device": "127.0.0.1:6639"}])
        self.assertEqual(api.options["otbr_log_level"], "notice")       # the other options stay
        self.assertEqual(api.calls, ["info", "save", "state", "restart"])
        # Removing it takes the radio out again; a stopped app isn't started for that.
        api.state, api.calls = "stopped", []
        r = self.run_ui(ui, ui.api_remove({"name": "thread-2"}))
        self.assertEqual(r, {"removed": "thread-2"})
        self.assertEqual(api.options["radios"], [{"name": "other", "network_device": "192.168.1.5:6638"}])
        self.assertEqual(api.calls, ["info", "save", "state"])
        # Removing a device for another app leaves the extra app alone.
        api.calls = []
        self.run_ui(ui, ui.api_remove({"name": "thread"}))
        self.assertEqual(api.calls, [])

    def test_add_to_a_stopped_app_starts_it(self):
        api = FakeApps(state="stopped")
        self.add(self.ui(api))
        self.assertEqual(api.calls, ["info", "save", "state", "start"])
        # Already listed (added in the app's own configuration): nothing to save or restart.
        api = FakeApps(radios=[{"name": "thread", "network_device": "127.0.0.1:6638"}])
        self.add(self.ui(api))
        self.assertEqual(api.calls, ["info", "state"])

    def test_name_or_address_taken_in_the_app(self):
        for taken in ({"name": "thread", "network_device": "192.168.1.5:6638"},
                      {"name": "elsewhere", "network_device": "127.0.0.1:6638"}):
            api = FakeApps(radios=[taken])
            ui = self.ui(api)
            with self.assertRaises(webui.HttpError) as cm:
                self.add(ui)
            self.assertIn("already has a radio", str(cm.exception))
            self.assertEqual(ui.mgr.devices, [])                        # nothing saved
            self.assertEqual(api.calls, ["info"])

    def test_app_refuses_the_options(self):
        api = FakeApps(fail_save=True)
        ui = self.ui(api)
        r = self.add(ui)
        self.assertEqual([d["name"] for d in ui.mgr.devices], ["thread"])  # the device works anyway
        self.assertIn("could not change the Extra Thread Border Routers app's configuration", r["hint"])
        self.assertIn("name `thread` and network_device `127.0.0.1:6638`", r["hint"])
        self.assertEqual(api.calls, ["info", "save"])

    def test_restarts_merge(self):
        api = FakeApps()
        ui = self.ui(api)

        async def go():
            ui.restart_soon(self.SLUG, restart=False, start=True)
            ui.restart_soon(self.SLUG, restart=True, start=False)
            await asyncio.gather(*ui.tasks)
        asyncio.run(go())
        self.assertEqual(api.calls, ["state", "restart"])


if __name__ == "__main__":
    unittest.main()
