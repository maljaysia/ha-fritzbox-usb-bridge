# SPDX-License-Identifier: MIT
"""Offline unit tests: descriptor parsing, endpoint layout, Z-Wave and HDLC framing."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "aura_bridge"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import aura_proto as P  # noqa: E402
import fake_aura_box as F  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
