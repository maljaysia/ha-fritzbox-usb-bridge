# SPDX-License-Identifier: MIT
"""Offline unit tests: descriptor parsing, endpoint layout, Z-Wave and HDLC framing, app restarts."""
import asyncio
import contextlib
import http.server
import json
import logging
import os
import socketserver
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "aura_bridge"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import aura_proto as P  # noqa: E402
import fake_aura_box as F  # noqa: E402
import run  # noqa: E402
import supervisor_api  # noqa: E402

logging.getLogger("aura-bridge").addHandler(logging.NullHandler())  # keep test output clean


class Layout(unittest.TestCase):
    def test_esp32c6_usb_serial_jtag(self):
        # CDC control (0), CDC data (1), vendor JTAG (2): the data interface must win.
        L = B.choose_layout(0x303A, F.ESP_CFG)
        self.assertEqual((L.driver, L.ctrl_if, L.data_if, L.ep_out, L.ep_in), ("cdc-acm", 0, 1, 0x21, 0xA1))

    def test_cp2102n(self):
        L = B.choose_layout(0x10C4, F.CP_CFG)
        self.assertEqual((L.driver, L.ctrl_if, L.data_if, L.ep_out, L.ep_in), ("cp210x", 0, 0, 0x22, 0xA2))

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


if __name__ == "__main__":
    unittest.main()
